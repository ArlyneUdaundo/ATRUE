from decimal import Decimal, InvalidOperation
from datetime import date, datetime

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import FieldDoesNotExist, PermissionDenied, ValidationError
from django.db.models import Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.clickjacking import xframe_options_sameorigin

from atrue_core.decorators import manager_required
from atrue_core.services import (
    bill_for_booking,
    log_activity,
    record_payment,
    record_transaction,
    refund_payment,
)

from simulation.models import BILLING_OFFICER_ROLE_CODES

from .models import AdditionalTransaction, Bill, Cancellation, Payment, Receipt


def _has_stored_field(instance, name):
    """True when ``name`` is a real column, not a read-only derived property."""
    try:
        instance._meta.get_field(name)
    except FieldDoesNotExist:
        return False
    return True


def _billing_assignment_can_review_booking(assignment, booking, establishment):
    """Keep billing review scoped to the assigned service or airline session."""
    if assignment is None or establishment is None:
        return False
    if assignment.role != 'AIRLINE_BILLING_OFFICER':
        return establishment.pk == assignment.establishment_id
    if (booking._meta.app_label != 'airlines'
            or establishment.type != establishment.Type.AIRLINE
            or assignment.session_id is None):
        return False

    from simulation.models import (
        SimulationAssignmentTaskCompletion, SimulationRoleAssignment,
    )

    booking_reference = getattr(booking, 'booking_reference', '')
    if (booking_reference
            and SimulationAssignmentTaskCompletion.objects.filter(
                booking_reference=booking_reference,
                assignment__role='PASSENGER_AIRLINE',
                assignment__session_id=assignment.session_id,
            ).exists()):
        return True
    return SimulationRoleAssignment.objects.filter(
        student_id=getattr(booking, 'passenger_id', None),
        role='PASSENGER_AIRLINE',
        status__in=('ACTIVE', 'DONE'),
        session_id=assignment.session_id,
    ).exists()


@login_required
def payment_review(request):
    """Billing Officer queue for verifying payments before reservation confirmation."""
    from simulation.models import SimulationRoleAssignment
    from .cancellation import booking_summary

    assignment_id = request.session.get('active_simulation_task_assignment')
    assignment = (SimulationRoleAssignment.objects.filter(
        pk=assignment_id, student=request.user, role__in=BILLING_OFFICER_ROLE_CODES,
        status='ACTIVE'
    ).select_related('session').first() if assignment_id else None)
    eligible_assignments = SimulationRoleAssignment.objects.filter(
        student=request.user, role__in=BILLING_OFFICER_ROLE_CODES, status='ACTIVE',
        session__isnull=False, establishment__isnull=False,
    ).select_related('session', 'establishment')
    if assignment is None:
        establishment_ids = list(eligible_assignments.order_by().values_list(
            'establishment_id', flat=True).distinct()[:2])
        if len(establishment_ids) == 1:
            assignment = eligible_assignments.filter(
                establishment_id=establishment_ids[0]).first()
    is_admin = request.user.is_staff or request.user.is_superuser
    is_airline_billing_officer = bool(
        assignment and assignment.role == 'AIRLINE_BILLING_OFFICER')
    if not is_admin and (assignment is None or assignment.establishment_id is None):
        raise PermissionDenied(
            'Open payment review from the assigned establishment task. Each Billing Officer assignment covers one establishment.')

    if (request.method == 'POST' and request.POST.get('cancellation_id')
            and is_airline_billing_officer and not is_admin):
        messages.error(request, 'Airline Billing Officers can confirm submitted payments only.')
        return redirect('transactions:payment_review')
    if request.method == 'POST' and request.POST.get('cancellation_id'):
        return _process_refund_request(request, assignment, is_admin)

    refund_rows = []
    requested = Cancellation.objects.filter(
        status=Cancellation.Status.REQUESTED,
    ).select_related('content_type', 'requested_by').order_by('requested_at')
    if is_airline_billing_officer and not is_admin:
        requested = requested.none()
    for cancellation in requested:
        booking = cancellation.booking
        if booking is None:
            continue
        try:
            from simulation.completion import establishment_for_booking
            establishment = establishment_for_booking(booking)
        except Exception:
            continue
        if (not is_admin and assignment is not None
                and (establishment is None
                     or establishment.pk != assignment.establishment_id)):
            continue
        if cancellation.content_type.app_label == 'airlines':
            from airlines.services import cancellation_quote
            try:
                quote = cancellation_quote(booking)
            except Exception:
                continue
        else:
            from atrue_core.services import bill_for_booking
            bill = bill_for_booking(booking)
            paid = bill.amount_paid if bill is not None else 0
            quote = {
                'bill': bill, 'paid': paid, 'refundable': True,
                'has_fare_terms': False, 'cancellation_fee': 0,
                'refund_due': paid,
            }
        refund_rows.append({
            'cancellation': cancellation,
            'booking': booking,
            'booking_details': booking_summary(booking),
            'establishment': establishment,
            'quote': quote,
            'customer_name': (
                getattr(getattr(booking, 'customer', None), 'get_full_name', lambda: '')()
                or getattr(getattr(booking, 'customer', None), 'username', '')
                or getattr(getattr(booking, 'passenger', None), 'get_full_name', lambda: '')()
                or getattr(getattr(booking, 'passenger', None), 'username', '')
            ),
        })

    bills = Bill.objects.filter(status=Bill.Status.FULLY_PAID, verified_at__isnull=True)
    rows = []
    seen_bill_ids = set()
    pending_payments = Payment.objects.filter(status=Payment.Status.PENDING, bill__isnull=False)
    for payment in pending_payments.select_related('bill', 'customer').prefetch_related('bill__payments'):
        bill = payment.bill
        booking = payment.booking or bill.booking
        travel_order = getattr(bill, 'travel_order', None)
        if booking is None and travel_order:
            first_item = travel_order.items.select_related('content_type').first()
            booking = first_item.booking if first_item else None
        if booking is None:
            continue
        try:
            from simulation.completion import establishment_for_booking
            establishment = establishment_for_booking(booking)
        except Exception:
            continue
        if (not is_admin and assignment is not None
                and not _billing_assignment_can_review_booking(
                    assignment, booking, establishment)):
            continue
        if request.method == 'POST' and request.POST.get('payment_id') == str(payment.pk):
            if request.POST.get('action') != 'confirm_payment' or payment.status != Payment.Status.PENDING:
                messages.error(request, 'This payment is no longer pending confirmation.')
                return redirect('transactions:payment_review')
            if payment.amount <= 0 or payment.amount > bill.balance_due:
                messages.error(request, 'This payment exceeds the current bill balance and cannot be confirmed.')
                return redirect('transactions:payment_review')
            bill.add_payment(payment.amount)
            payment.status = Payment.Status.PAID
            payment.paid_at = timezone.now()
            payment.save(update_fields=['status', 'paid_at'])
            Receipt.objects.create(
                payment=payment, bill=bill, customer=payment.customer,
                amount=payment.amount,
                remark=(
                    f'Payment verified by {request.user.get_username()} '
                    f'for {bill.bill_reference}'
                ),
            )
            if bill.status == Bill.Status.FULLY_PAID:
                bill.verified_by = request.user
                bill.verified_at = timezone.now()
                bill.save(update_fields=['verified_by', 'verified_at'])
            bookings_to_notify = [booking]
            if travel_order:
                bookings_to_notify = [item.booking for item in travel_order.items.select_related('content_type')
                                      if item.booking is not None]
                travel_order.amount_paid = bill.amount_paid
                travel_order.balance_due = bill.balance_due
                if bill.verified_at:
                    travel_order.status = travel_order.Status.CONFIRMED
                travel_order.save(update_fields=['amount_paid', 'balance_due', 'status'])
            if bill.verified_at and travel_order:
                from atrue_core.services import bill_for_booking
                for order_booking in bookings_to_notify:
                    linked_bill = bill_for_booking(order_booking)
                    if linked_bill:
                        linked_bill.amount_paid = linked_bill.total_amount
                        linked_bill.balance_due = 0
                        linked_bill.status = Bill.Status.FULLY_PAID
                        linked_bill.verified_by = request.user
                        linked_bill.verified_at = timezone.now()
                        linked_bill.save(update_fields=[
                            'amount_paid', 'balance_due', 'status', 'verified_by', 'verified_at'])
                    if _has_stored_field(order_booking, 'amount_paid'):
                        order_booking.amount_paid = linked_bill.total_amount if linked_bill else bill.amount_paid
                        update_fields = ['amount_paid']
                        if _has_stored_field(order_booking, 'balance_due'):
                            order_booking.balance_due = linked_bill.balance_due if linked_bill else 0
                            update_fields.append('balance_due')
                        order_booking.save(update_fields=update_fields)
            elif _has_stored_field(booking, 'amount_paid'):
                booking.amount_paid = bill.amount_paid
                update_fields = ['amount_paid']
                if _has_stored_field(booking, 'balance_due'):
                    booking.balance_due = bill.balance_due
                    update_fields.append('balance_due')
                booking.save(update_fields=update_fields)
            log_activity(
                request.user, 'Payment verified', bill.bill_reference,
                session=assignment.session if assignment else None,
                establishment=establishment,
            )
            if bill.verified_at:
                for confirmed_booking in bookings_to_notify:
                    try:
                        from simulation.completion import establishment_for_booking
                        booking_establishment = establishment_for_booking(confirmed_booking)
                    except Exception:
                        booking_establishment = establishment
                    _notify_reservation_officers(
                        confirmed_booking, booking_establishment, assignment, bill)
                    from simulation.completion import (
                        record_guest_payment_verified,
                    )
                    record_guest_payment_verified(
                        confirmed_booking,
                        session=assignment.session if assignment else None,
                        actor=request.user,
                        task_assignment_id=assignment.pk if assignment else None,
                    )
                messages.success(
                    request,
                    f'Payment confirmed for {bill.bill_reference}. The booking is now awaiting Reservation Officer confirmation.',
                )
            else:
                messages.success(request, f'Partial payment confirmed for {bill.bill_reference}. Remaining balance is still due.')
            return redirect('transactions:payment_review')
        rows.append({
            'bill': bill, 'booking': booking, 'establishment': establishment,
            'payment': payment, 'needs_recording': False,
            'can_verify': True,
            'booking_type': booking._meta.verbose_name.title(),
            'check_in': getattr(booking, 'check_in', None),
            'check_out': getattr(booking, 'check_out', None),
        })
        seen_bill_ids.add(bill.pk)

    for bill in bills.select_related('customer').prefetch_related('payments'):
        booking = bill.booking
        travel_order = getattr(bill, 'travel_order', None)
        if booking is None and travel_order:
            first_item = travel_order.items.select_related('content_type').first()
            booking = first_item.booking if first_item else None
        if booking is None:
            continue
        establishment = None
        try:
            from simulation.completion import establishment_for_booking
            establishment = establishment_for_booking(booking)
        except Exception:
            continue
        if (not is_admin and assignment is not None
                and not _billing_assignment_can_review_booking(
                    assignment, booking, establishment)):
            continue
        if request.method == 'POST' and request.POST.get('bill_id') == str(bill.pk):
            if bill.status != Bill.Status.FULLY_PAID:
                messages.error(request, 'Only fully paid bills can be verified.')
                return redirect('transactions:payment_review')
            bill.verified_by = request.user
            bill.verified_at = timezone.now()
            bill.save(update_fields=['verified_by', 'verified_at'])
            log_activity(
                request.user, 'Payment verified', bill.bill_reference,
                session=assignment.session if assignment else None,
                establishment=establishment,
            )
            from simulation.completion import record_guest_payment_verified
            record_guest_payment_verified(
                booking,
                session=assignment.session if assignment else None,
                actor=request.user,
                task_assignment_id=assignment.pk if assignment else None,
            )
            if booking.status == 'PENDING':
                _notify_reservation_officers(booking, establishment, assignment, bill)
                messages.success(
                    request,
                    f'Payment for {bill.bill_reference} verified. The booking is awaiting Reservation Officer confirmation.',
                )
            else:
                messages.success(request, f'Payment for {bill.bill_reference} verified.')
            return redirect('transactions:payment_review')
        rows.append({
            'bill': bill, 'booking': booking, 'establishment': establishment,
            'can_verify': True,
            'needs_recording': False,
            'booking_type': booking._meta.verbose_name.title(),
            'check_in': getattr(booking, 'check_in', None),
            'check_out': getattr(booking, 'check_out', None),
        })
        seen_bill_ids.add(bill.pk)

    # Keep every saved booking visible to the Billing Officer, including
    # pay-later bookings that do not have a Payment row yet. They can be
    # reviewed here, but approval remains unavailable until the bill is paid.
    waiting_bills = Bill.objects.filter(
        status__in=[Bill.Status.UNPAID, Bill.Status.PARTIALLY_PAID],
        verified_at__isnull=True,
    ).select_related('customer').prefetch_related('payments')
    for bill in waiting_bills:
        if bill.pk in seen_bill_ids:
            continue
        booking = bill.booking
        travel_order = getattr(bill, 'travel_order', None)
        if booking is None and travel_order:
            first_item = travel_order.items.select_related('content_type').first()
            booking = first_item.booking if first_item else None
        if booking is None:
            continue
        try:
            from simulation.completion import establishment_for_booking
            establishment = establishment_for_booking(booking)
        except Exception:
            continue
        if (not is_admin and assignment is not None
                and not _billing_assignment_can_review_booking(
                    assignment, booking, establishment)):
            continue
        rows.append({
            'bill': bill, 'booking': booking, 'establishment': establishment,
            'payment': None, 'can_verify': False,
            'needs_recording': False,
            'booking_type': booking._meta.verbose_name.title(),
            'check_in': getattr(booking, 'check_in', None),
            'check_out': getattr(booking, 'check_out', None),
        })
    return render(request, 'transactions/payment_review.html', {
        'rows': rows,
        'refund_rows': refund_rows,
        'active_assignment': assignment,
    })


def _process_refund_request(request, assignment, is_admin):
    """Approve or reject a booking cancellation/refund request."""
    from airlines.services import AirlineWorkflowError, process_cancellation_refund
    from simulation.completion import establishment_for_booking

    action = request.POST.get('action')
    if action not in ('approve_refund', 'reject_refund'):
        messages.error(request, 'Select whether to approve or reject this refund request.')
        return redirect('transactions:payment_review')

    cancellation = Cancellation.objects.filter(
        pk=request.POST.get('cancellation_id'),
        status=Cancellation.Status.REQUESTED,
    ).select_related('content_type').first()
    if cancellation is None:
        messages.error(request, 'This cancellation request is no longer waiting for review.')
        return redirect('transactions:payment_review')

    booking = cancellation.booking
    if booking is None:
        messages.error(request, 'The booking for this cancellation request no longer exists.')
        return redirect('transactions:payment_review')

    try:
        establishment = establishment_for_booking(booking)
    except Exception:
        establishment = None
    if (not is_admin and assignment is not None
            and (establishment is None
                 or establishment.pk != assignment.establishment_id)):
        raise PermissionDenied(
            'This cancellation request is outside your assigned establishment.')

    if cancellation.content_type.app_label != 'airlines':
        from .cancellation import process_generic_cancellation
        try:
            result = process_generic_cancellation(
                cancellation, request.user,
                approve=action == 'approve_refund',
                remarks=request.POST.get('review_remarks', ''),
            )
        except ValidationError as exc:
            messages.error(request, ' '.join(exc.messages))
        else:
            reference = booking.booking_reference
            if result['approved']:
                messages.success(
                    request,
                    f'Cancellation for {reference} approved. '
                    f'PHP {result["refunded"]:,.2f} was refunded.')
            else:
                messages.success(
                    request, f'Cancellation for {reference} rejected.')
        return redirect('transactions:payment_review')

    try:
        result = process_cancellation_refund(
            cancellation, request.user,
            approve=action == 'approve_refund',
            remarks=request.POST.get('review_remarks', ''),
        )
    except AirlineWorkflowError as exc:
        messages.error(request, str(exc))
        return redirect('transactions:payment_review')

    if result['approved']:
        messages.success(
            request,
            f'Cancellation request for {booking.booking_reference} approved. '
            f'PHP {result["refunded"]:,.2f} was refunded.')
    else:
        messages.success(
            request,
            f'Cancellation request for {booking.booking_reference} rejected.')
    return redirect('transactions:payment_review')


def _notify_reservation_officers(booking, establishment, assignment, bill):
    from simulation.models import SimulationRoleAssignment
    from notifications.models import Notification
    from notifications.services import notify_many

    reservation_roles = (
        'HOTEL_RESERVATION_OFFICER', 'RESORT_RESERVATION_OFFICER',
        'RESTAURANT_RESERVATION_OFFICER', 'STAYCATION_RESERVATION_OFFICER',
        'LANDMARK_RESERVATION_OFFICER', 'AIRLINE_RESERVATION_AGENT',
        'TRANSPORT_RESERVATION_OFFICER', 'TRANSPORT_RESERVATION_AGENT',
        'ACTIVITY_RESERVATION_OFFICER', 'TOUR_PACKAGE_RESERVATION_OFFICER',
        'TOUR_RESERVATION_AGENT', 'TRAVEL_AGENCY_RESERVATION_OFFICER',
        'TRAVEL_AGENCY_RESERVATION_AGENT',
    )
    if (establishment is not None
            and establishment.type == establishment.Type.AIRLINE
            and assignment is not None
            and assignment.role == 'AIRLINE_BILLING_OFFICER'
            and assignment.session_id is not None):
        officers = SimulationRoleAssignment.objects.filter(
            role='AIRLINE_RESERVATION_AGENT',
            status=SimulationRoleAssignment.AssignmentStatus.ACTIVE,
            session_id=assignment.session_id,
        ).select_related('student')
    else:
        officers = SimulationRoleAssignment.objects.filter(
            role__in=reservation_roles,
            status=SimulationRoleAssignment.AssignmentStatus.ACTIVE,
            establishment=establishment,
        ).select_related('student')
        if assignment is not None:
            officers = officers.filter(session=assignment.session)
    notify_many(
        [row.student for row in officers],
        Notification.Type.GENERAL,
        f'Payment verified for reservation {booking.booking_reference}. '
        'Review and confirm the reservation.',
        session=assignment.session if assignment else None,
        establishment=establishment,
        related_object=booking,
    )


def _money(value):
    try:
        return Decimal(value)
    except (InvalidOperation, TypeError, ValueError):
        return Decimal(0)


def _row_date(value):
    """Extract a plain date from a row's sort/filter value.

    Pending payments store an int (their pk) instead of a datetime, so
    never let that crash the date filters.
    """
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return None


def _package_scope(request):
    from tour_package.scope import GUEST_ROLES, package_ids_for_roles
    return package_ids_for_roles(request, GUEST_ROLES)


def _package_booking_accessible(request, booking):
    if booking is None or booking._meta.app_label != 'tour_package':
        return True
    allowed = _package_scope(request)
    return allowed is None or booking.package_id in allowed


def _hide_unassigned_package_links(request, queryset, *, linked_prefix=''):
    allowed = _package_scope(request)
    if allowed is None:
        return queryset
    from tour_package.models import Booking as TourPackageBooking
    disallowed = TourPackageBooking.objects.exclude(package_id__in=allowed).values('pk')
    link = f'{linked_prefix}content_type__'
    return queryset.exclude(
        Q(**{f'{link}app_label': 'tour_package', f'{link}model': 'booking'})
        & Q(**{f'{linked_prefix}object_id__in': disallowed})
    )


def _user_bookings(user, request=None):
    """Collect (booking, service) pairs across all service apps (BR-018 picker)."""
    pairs = []
    try:
        from airlines.models import Booking as AirlineBooking
        for b in AirlineBooking.objects.filter(passenger=user):
            pairs.append((b, 'flight'))
    except Exception:
        pass
    try:
        from hotels.models import Booking as HotelBooking
        for b in HotelBooking.objects.filter(customer=user):
            pairs.append((b, 'hotel'))
    except Exception:
        pass
    try:
        from resorts.models import Reservation as ResortReservation
        for b in ResortReservation.objects.filter(customer=user):
            pairs.append((b, 'resort'))
    except Exception:
        pass
    try:
        from staycations.models import Reservation as StaycationReservation
        for b in StaycationReservation.objects.filter(customer=user):
            pairs.append((b, 'staycation'))
    except Exception:
        pass
    try:
        from restaurants.models import Reservation as RestoReservation
        for b in RestoReservation.objects.filter(customer=user):
            pairs.append((b, 'restaurant'))
    except Exception:
        pass
    try:
        from transportation.models import Booking as TransportBooking
        for b in TransportBooking.objects.filter(customer=user):
            pairs.append((b, 'transport'))
    except Exception:
        pass
    try:
        from landmarks.models import Ticket as LandmarkTicket
        for b in LandmarkTicket.objects.filter(customer=user):
            pairs.append((b, 'ticket'))
    except Exception:
        pass
    try:
        from activities.models import Booking as ActivityBooking
        for b in ActivityBooking.objects.filter(customer=user):
            pairs.append((b, 'activity'))
    except Exception:
        pass
    try:
        from tour_package.models import Booking as TourPackageBooking
        packages = TourPackageBooking.objects.filter(customer=user)
        if request is not None:
            from tour_package.scope import may_book_package
        for b in packages:
            if request is None or may_book_package(request, b.package_id):
                pairs.append((b, 'package'))
    except Exception:
        pass
    pairs.sort(key=lambda p: getattr(p[0], 'created_at', None) or p[0].pk, reverse=True)
    namespace_map = {
        'flight': 'airlines',
        'hotel': 'hotels',
        'resort': 'resorts',
        'staycation': 'staycations',
        'restaurant': 'restaurants',
        'transport': 'transportation',
        'ticket': 'landmarks',
        'activity': 'activities',
        'package': 'tour_package',
    }
    return [
        {
            'booking': booking,
            'service': service,
            'app_label': booking._meta.app_label,
            'model_name': booking._meta.model_name,
            'pk': booking.pk,
            'reference': booking.booking_reference,
            'label': str(booking),
            'detail_url': reverse(f"{namespace_map[service]}:booking_detail", args=[booking.pk]),
        }
        for booking, service in pairs
    ]


@login_required
def transaction_list(request):
    user = request.user
    bills = Bill.objects.filter(customer=user).prefetch_related('payments')
    payments = Payment.objects.select_related('bill').filter(customer=user).order_by('-paid_at')
    receipts = Receipt.objects.select_related('bill').filter(customer=user)
    from .models import TravelOrder
    orders = TravelOrder.objects.filter(customer=user).prefetch_related('items')
    bills = _hide_unassigned_package_links(request, bills)
    payments = _hide_unassigned_package_links(request, payments)
    receipts = _hide_unassigned_package_links(request, receipts, linked_prefix='bill__')
    allowed = _package_scope(request)
    if allowed is not None:
        from django.contrib.contenttypes.models import ContentType
        package_booking_type = ContentType.objects.get(app_label='tour_package', model='booking')
        from tour_package.models import Booking as TourPackageBooking
        disallowed = TourPackageBooking.objects.exclude(package_id__in=allowed).values('pk')
        orders = orders.exclude(
            items__content_type=package_booking_type,
            items__object_id__in=disallowed,
        ).distinct()
    return render(request, 'transactions/list.html', {
        'bills': bills,
        'payments': payments,
        'receipts': receipts,
        'orders': orders,
    })


def _linked_booking_ref(record):
    """Best-effort booking reference for a payment/additional transaction."""
    booking = getattr(record, 'booking', None)
    bill = getattr(record, 'bill', None)
    target = booking or (bill.booking if bill else None)
    if target is not None:
        return getattr(target, 'booking_reference', '') or str(target.pk)
    return ''


@manager_required
def admin_list(request):
    """FR-006 List of Transactions – search/filter/sort across payments,
    refunds and additional (adjustment) transactions."""
    payments = list(Payment.objects.select_related('bill', 'bill__customer', 'customer').all())
    adjustments = list(AdditionalTransaction.objects.select_related('customer').all())

    rows = []
    for p in payments:
        rows.append({
            'reference': p.payment_reference,
            'booking_ref': _linked_booking_ref(p),
            'customer': p.customer.get_full_name() or p.customer.username,
            'date': p.paid_at or p.pk,
            'type': ('Refund' if p.status in (
                Payment.Status.REFUNDED, Payment.Status.PARTIALLY_REFUNDED)
                else 'Booking Payment'),
            'amount': p.amount,
            'status': {
                'PENDING': 'Pending', 'PAID': 'Completed',
                'PARTIALLY_REFUNDED': 'Partially Refunded',
                'REFUNDED': 'Refunded',
            }.get(p.status, p.status),
            'bill_id': p.bill_id,
        })
    for a in adjustments:
        rows.append({
            'reference': a.transaction_reference,
            'booking_ref': _linked_booking_ref(a),
            'customer': a.customer.get_full_name() or a.customer.username,
            'date': a.created_at,
            'type': f"Adjustment - {a.get_transaction_type_display()}",
            'amount': a.total_amount,
            'status': a.get_status_display(),
            'bill_id': None,
        })

    q = (request.GET.get('q') or '').strip()
    ttype = request.GET.get('type', '')
    status = request.GET.get('status', '')
    date_from = request.GET.get('date_from', '')
    date_to = request.GET.get('date_to', '')
    amount_min = _money(request.GET.get('amount_min') or 0)
    amount_max = _money(request.GET.get('amount_max') or 0)
    sort = request.GET.get('sort', 'date')

    if q:
        rows = [r for r in rows if q.lower() in r['reference'].lower()
                or q.lower() in r['booking_ref'].lower()
                or q.lower() in r['customer'].lower()]
    if ttype == 'payment':
        rows = [r for r in rows if r['type'] == 'Booking Payment']
    elif ttype == 'refund':
        rows = [r for r in rows if r['type'] == 'Refund']
    elif ttype == 'adjustment':
        rows = [r for r in rows if r['type'].startswith('Adjustment')]
    elif ttype:
        rows = [r for r in rows if r['type'].lower() == ttype.lower()]
    if status:
        rows = [r for r in rows if r['status'].lower() == status.lower()]
    if date_from:
        try:
            dmin = date.fromisoformat(date_from)
            rows = [r for r in rows if _row_date(r['date']) is not None and _row_date(r['date']) >= dmin]
        except ValueError:
            pass
    if date_to:
        try:
            dmax = date.fromisoformat(date_to)
            rows = [r for r in rows if _row_date(r['date']) is not None and _row_date(r['date']) <= dmax]
        except ValueError:
            pass
    if amount_min > 0:
        rows = [r for r in rows if r['amount'] >= amount_min]
    if amount_max > 0:
        rows = [r for r in rows if r['amount'] <= amount_max]
    if sort == 'amount':
        rows.sort(key=lambda r: r['amount'], reverse=True)
    elif sort == 'type':
        rows.sort(key=lambda r: r['type'])
    elif sort == 'status':
        rows.sort(key=lambda r: r['status'])
    else:
        rows.sort(key=lambda r: r['date'], reverse=True)

    return render(request, 'transactions/admin_list.html', {
        'rows': rows,
        'q': q,
        'ttype': ttype,
        'status': status,
        'date_from': date_from,
        'date_to': date_to,
        'amount_min': amount_min,
        'amount_max': amount_max,
        'sort': sort,
        'transaction_types': [
            ('payment', 'Booking Payment'), ('refund', 'Refund'),
            ('adjustment', 'Adjustment'), ('other', 'Other'),
        ],
        'status_choices': [('Pending', 'Pending'), ('Completed', 'Completed'),
                           ('Failed', 'Failed'), ('Cancelled', 'Cancelled'),
                           ('Partially Refunded', 'Partially Refunded'),
                           ('Refunded', 'Refunded')],
    })


@login_required
def bill_detail(request, bill_id):
    bill = get_object_or_404(Bill.objects.prefetch_related('payments', 'receipts'), pk=bill_id)
    if bill.customer_id != request.user.id:
        messages.warning(request, "You cannot view this bill.")
        return redirect('transactions:list')
    booking = bill.booking
    if not _package_booking_accessible(request, booking):
        raise PermissionDenied('This Tour Package booking is not assigned to your account.')

    if request.method == 'POST':
        action = request.POST.get('action')
        if action == 'pay':
            amount = _money(request.POST.get('amount') or 0)
            method = request.POST.get('payment_method', 'GCASH')
            if amount <= 0:
                messages.error(request, "Enter a valid amount to pay.")
            elif amount > bill.balance_due:
                messages.error(request, "The amount cannot exceed the remaining balance.")
            else:
                try:
                    record_payment(
                        customer=request.user,
                        amount=amount,
                        method=method,
                        service=bill.service,
                        description=f"Payment submission for {bill.bill_reference}",
                        bill=bill,
                        booking=booking,
                    )
                except ValueError as exc:
                    messages.error(request, str(exc))
                else:
                    messages.success(request, "Payment submitted. It will remain pending until the Billing Officer confirms receipt.")
                    if booking is not None and booking._meta.app_label == 'airlines':
                        from airlines.services import _notify_billing_officers
                        _notify_billing_officers(
                            booking,
                            f'Payment for flight booking {booking.booking_reference} '
                            'is waiting for your verification.',
                            title='Flight payment awaiting verification',
                            session_wide=True,
                        )
        elif action == 'refund':
            payment = get_object_or_404(
                Payment, pk=request.POST.get('payment_id'), customer=request.user,
                bill=bill)
            if not payment.can_refund:
                messages.warning(request, "This payment has no refundable balance.")
            else:
                try:
                    refund_payment(
                        payment=payment, user=request.user,
                        amount=request.POST.get('amount') or None,
                        description=f"Refund from {bill.bill_reference}")
                except ValueError as exc:
                    messages.error(request, str(exc))
                else:
                    messages.success(request, "Payment refunded.")
        elif action == 'additional':
            purchase_type = request.POST.get('transaction_type', AdditionalTransaction.TransactionType.ADDITIONAL_SERVICE)
            description = request.POST.get('description', '').strip()
            quantity = int(request.POST.get('quantity') or 1)
            rate = _money(request.POST.get('rate') or 0)
            total = quantity * rate
            if not description or total <= 0:
                messages.error(request, "Provide a description and a valid rate.")
            elif booking is None:
                messages.error(request, "This bill is not linked to a booking; additional transactions cannot be added.")
            else:
                additional = AdditionalTransaction.objects.create(
                    customer=request.user,
                    transaction_type=purchase_type,
                    description=description,
                    quantity=quantity,
                    rate=rate,
                    total_amount=total,
                    status=AdditionalTransaction.Status.UNPAID,
                )
                additional.link_to_booking(booking)
                additional.save(update_fields=['content_type', 'object_id'])
                log_activity(request.user, "Additional transaction recorded",
                             f"{additional.transaction_reference} - {description} ({total})")
                record_transaction('ADDITIONAL_TRANSACTION', additional.transaction_reference, request.user,
                                   f"Additional transaction {additional.transaction_reference} - {description}")
        return redirect('transactions:bill_detail', bill.id)

    additional_transactions = AdditionalTransaction.objects.filter(
        content_type=bill.content_type,
        object_id=bill.object_id,
        customer=request.user,
    ).order_by('-created_at') if bill.content_type_id else AdditionalTransaction.objects.none()
    pending_payments = bill.payments.filter(status=Payment.Status.PENDING)

    payment_summary = {
        'establishment_name': bill.service.replace('_', ' ').title(),
        'establishment_image': '',
        'reference': getattr(booking, 'booking_reference', '') or bill.bill_reference,
        'quantity': 1,
        'quantity_label': 'Selected items',
        'start_date': None,
        'end_date': None,
        'details': [],
    }
    if booking is not None:
        app = booking._meta.app_label
        establishment = None
        if app == 'hotels':
            entry = booking.room_entries.select_related('room__hotel').first()
            establishment = entry.room.hotel if entry else None
            payment_summary['quantity'] = getattr(booking, 'number_of_rooms', 1) or 1
            payment_summary['quantity_label'] = 'Rooms'
            payment_summary['start_date'] = getattr(booking, 'check_in', None)
            payment_summary['end_date'] = getattr(booking, 'check_out', None)
            payment_summary['details'] = [
                f"{entry.room.get_room_type_display()} · Room {entry.room.room_number}"
                for entry in booking.room_entries.select_related('room').all()
            ]
        elif app == 'resorts':
            establishment = booking.unit.resort
            payment_summary['start_date'] = getattr(booking, 'check_in', None)
            payment_summary['end_date'] = getattr(booking, 'check_out', None)
            payment_summary['details'] = [str(booking)]
        elif app == 'staycations':
            establishment = booking.staycation
            payment_summary['start_date'] = getattr(booking, 'check_in', None)
            payment_summary['end_date'] = getattr(booking, 'check_out', None)
            payment_summary['details'] = [str(booking)]
        elif app == 'restaurants':
            establishment = booking.table.restaurant
            payment_summary['quantity_label'] = 'Tables'
            payment_summary['start_date'] = booking.reservation_datetime
            payment_summary['details'] = [
                f'Table {booking.table.table_number} · '
                f'{booking.number_of_guests} guest(s) · '
                f'{booking.reservation_datetime:%I:%M %p}',
            ]
        elif app == 'activities':
            establishment = booking.activity.provider
            payment_summary['details'] = [str(booking)]
        elif app == 'tour_package':
            establishment = booking.package
            payment_summary['details'] = [str(booking)]
        elif app == 'landmarks':
            establishment = booking.destination
            payment_summary['details'] = [str(booking)]
        elif app == 'airlines':
            establishment = booking.flight.airline
            payment_summary['start_date'] = getattr(booking.flight, 'departure_time', None)
            payment_summary['details'] = [str(booking)]
        elif app == 'transportation':
            establishment = booking.vehicle.agency
            payment_summary['quantity'] = booking.passengers
            payment_summary['quantity_label'] = 'Passengers'
            payment_summary['start_date'] = booking.schedule
            payment_summary['details'] = [
                f'{booking.vehicle.label} · {booking.vehicle.plate_number}',
                f'{booking.pickup_location} → {booking.drop_off_location}',
                f'{booking.distance_km} km · {booking.duration_hours} hour(s)',
            ]
            if booking.driver_id:
                payment_summary['details'].append(
                    f'Driver: {booking.driver.full_name}')
        else:
            payment_summary['details'] = [str(booking)]

        if establishment is not None:
            payment_summary['establishment_name'] = establishment.name
            if app == 'airlines':
                photo = getattr(establishment, 'logo_photo', None)
            else:
                photos = getattr(establishment, 'photos', None)
                photo = photos.first() if photos is not None else None
            image = getattr(photo, 'image', None)
            if image and getattr(image, 'name', ''):
                try:
                    payment_summary['establishment_image'] = image.url
                except (ValueError, OSError):
                    pass
        if not payment_summary['establishment_image'] and app == 'activities':
            image = getattr(booking.activity, 'image', None)
            if image and getattr(image, 'name', ''):
                try:
                    payment_summary['establishment_image'] = image.url
                except (ValueError, OSError):
                    pass

    return render(request, 'transactions/bill.html', {
        'bill': bill,
        'booking': booking,
        'payment_summary': payment_summary,
        'payments': bill.payments.all(),
        'receipts': bill.receipts.all() if bill.pk else [],
        'additional_transactions': additional_transactions,
        'additional_types': AdditionalTransaction.TransactionType.choices,
        'pending_payments': pending_payments,
        'has_pending_payment': pending_payments.exists(),
    })


@login_required
def receipt_detail(request, receipt_id):
    receipt = get_object_or_404(Receipt.objects.select_related('bill', 'payment', 'customer'), pk=receipt_id)
    if receipt.customer_id != request.user.id and not request.user.is_staff:
        messages.warning(request, "You cannot view this receipt.")
        return redirect('transactions:list')
    booking = receipt.bill.booking if receipt.bill_id else None
    if not _package_booking_accessible(request, booking):
        raise PermissionDenied('This Tour Package payment is not assigned to your account.')
    return render(request, 'transactions/receipt.html', {'receipt': receipt})


@login_required
def additional_list(request):
    records = (AdditionalTransaction.objects
               .filter(customer=request.user)
               .order_by('-created_at'))
    records = _hide_unassigned_package_links(request, records)
    return render(request, 'transactions/additional.html', {
        'booking_pairs': _user_bookings(request.user, request),
        'additional_types': AdditionalTransaction.TransactionType.choices,
    })


@login_required
def additional_add(request):
    if request.method == 'POST':
        description = request.POST.get('description', '').strip()
        quantity = int(request.POST.get('quantity') or 1)
        rate = _money(request.POST.get('rate') or 0)
        purchase_type = request.POST.get('transaction_type', AdditionalTransaction.TransactionType.ADDITIONAL_SERVICE)
        booking_ref = request.POST.get('booking_ref', '')
        if not description or rate <= 0:
            messages.error(request, "Provide a description and a valid rate.")
            return redirect('transactions:additional_add')
        try:
            app_label, model_name, object_id = booking_ref.split(':')
        except ValueError:
            messages.error(request, "Choose the booking this additional charge belongs to.")
            return redirect('transactions:additional_add')
        booking = _resolve_booking(app_label, model_name, object_id)
        if booking is None or not _package_booking_accessible(request, booking):
            messages.error(request, "The selected booking could not be found.")
            return redirect('transactions:additional_add')
        total = quantity * rate
        additional = AdditionalTransaction.objects.create(
            customer=request.user,
            transaction_type=purchase_type,
            description=description,
            quantity=quantity,
            rate=rate,
            total_amount=total,
            status=AdditionalTransaction.Status.UNPAID,
        )
        additional.link_to_booking(booking)
        additional.save(update_fields=['content_type', 'object_id'])
        log_activity(request.user, "Additional transaction recorded",
                     f"{additional.transaction_reference} - {description} ({total})")
        bill = bill_for_booking(booking)
        record_transaction('ADDITIONAL_TRANSACTION', additional.transaction_reference, request.user,
                           f"Additional transaction {additional.transaction_reference} - {description}")
        messages.success(request, f"Additional transaction added: {additional.transaction_reference}")
        if bill:
            return redirect('transactions:bill_detail', bill.id)
        return redirect('transactions:additional_list')
    return render(request, 'transactions/additional.html', {
        'booking_pairs': _user_bookings(request.user, request),
        'additional_types': AdditionalTransaction.TransactionType.choices,
    })


def _resolve_booking(app_label, model_name, object_id):
    from django.apps import apps
    try:
        model = apps.get_model(app_label, model_name)
        return model.objects.get(pk=object_id)
    except Exception:
        return None


@login_required
def booking_list(request):
    """Unified 'My Bookings' across every service app (replaces removed bookings app)."""
    from .cancellation import (
        can_request_cancellation,
        latest_cancellation_request, pending_cancellation_request,
    )
    rows = []
    for item in _user_bookings(request.user, request):
        booking = item['booking']
        cancel_url = reverse(
            'transactions:request_cancellation',
            args=[booking._meta.app_label, booking._meta.model_name, booking.pk])
        rows.append({
            'item': item,
            'service': item['service'],
            'reference': booking.booking_reference,
            'details': str(booking),
            'status': booking.status,
            'created': getattr(booking, 'created_at', None) or booking.pk,
            'bill': bill_for_booking(booking),
            'detail_url': item['detail_url'],
            'cancel_url': (cancel_url
                           if can_request_cancellation(booking, request.user)
                           else ''),
            'pending_cancellation': pending_cancellation_request(booking),
            'latest_cancellation': latest_cancellation_request(booking),
        })
    rows.sort(key=lambda r: r['created'] or 0, reverse=True)
    return render(request, 'transactions/bookings.html', {'rows': rows})


@login_required
def request_booking_cancellation(request, app_label, model_name, object_id):
    """Ask for proof of ownership before accepting a cancellation request."""
    from .cancellation import (
        SERVICE_NAMESPACES, booking_summary, can_request_cancellation,
        latest_cancellation_request, pending_cancellation_request,
        request_cancellation, resolve_owned_booking,
    )

    booking = resolve_owned_booking(request.user, app_label, model_name, object_id)
    if booking is None:
        raise Http404('Booking not found.')
    if booking._meta.app_label == 'tour_package':
        from tour_package.scope import may_book_package
        if not may_book_package(request, booking.package_id):
            raise PermissionDenied(
                'This Tour Package booking is not assigned to your account.')

    namespace = SERVICE_NAMESPACES.get(app_label)
    detail_url = reverse(f'{namespace}:booking_detail', args=[booking.pk])

    if request.method == 'POST':
        cancellation = None
        from airlines.services import AirlineWorkflowError
        try:
            if app_label == 'airlines':
                from airlines.services import (
                    request_cancellation_refund as request_airline_cancellation,
                )
                cancellation = request_airline_cancellation(
                    booking, request.user,
                    reason=request.POST.get('reason', ''),
                    proof=request.FILES.get('proof'),
                    proof_type=request.POST.get('proof_type', ''),
                )
            else:
                cancellation = request_cancellation(
                    booking, request.user,
                    reason=request.POST.get('reason', ''),
                    proof=request.FILES.get('proof'),
                    proof_type=request.POST.get('proof_type', ''),
                )
        except (ValidationError, AirlineWorkflowError) as exc:
            for message in getattr(exc, 'messages', [str(exc)]):
                messages.error(request, message)
        else:
            messages.success(
                request,
                f'Cancellation request for {booking.booking_reference} submitted. '
                'It will be reviewed with the proof you uploaded.')
            return redirect(detail_url)
    else:
        cancellation = None

    return render(request, 'transactions/request_cancellation.html', {
        'booking': booking,
        'booking_details': booking_summary(booking),
        'detail_url': detail_url,
        'can_request': can_request_cancellation(booking, request.user),
        'pending_cancellation': pending_cancellation_request(booking),
        'latest_cancellation': latest_cancellation_request(booking),
        'proof_types': Cancellation.ProofType.choices,
        'submitted': cancellation,
    })
@xframe_options_sameorigin
@login_required
def trip_cart(request):
    return redirect('home')


@xframe_options_sameorigin
@login_required
def trip_cart_remove(request):
    return redirect('home')


@xframe_options_sameorigin
@login_required
def trip_cart_clear(request):
    return redirect('home')


@xframe_options_sameorigin
@login_required
def trip_cart_checkout(request):
    return redirect('home')

@xframe_options_sameorigin
@login_required
def order_detail(request, order_id):
    from .models import TravelOrder
    order = get_object_or_404(TravelOrder.objects.prefetch_related('items'), pk=order_id, customer=request.user)
    allowed = _package_scope(request)
    if allowed is not None:
        for item in order.items.all():
            if (item.content_type.app_label == 'tour_package'
                    and item.content_type.model == 'booking'
                    and not _package_booking_accessible(
                        request, item.content_type.get_object_for_this_type(pk=item.object_id))):
                raise PermissionDenied('This order contains an unassigned Tour Package booking.')
    return render(request, 'transactions/order_detail.html', {
        'order': order,
        'is_resort_order': order.items.filter(service='resort').exists(),
    })

@xframe_options_sameorigin
@login_required
def establishment_booking(request):
    """Review and pay for multiple resources from ONE establishment only."""
    from django.contrib.contenttypes.models import ContentType
    from django.db import transaction as db_transaction
    from atrue_core.services import bill_for_booking, create_bill, record_payment, record_transaction, make_reference, log_activity
    from .models import TravelOrder, TravelOrderItem
    from .establishment_flow import resolve, clear

    resolved, meta = resolve(request)
    if not resolved:
        messages.warning(request, 'There are no pending items in this establishment booking.')
        return redirect('home')
    allowed = _package_scope(request)
    if allowed is not None and any(
            booking._meta.app_label == 'tour_package'
            and booking.package_id not in allowed
            for _, booking in resolved):
        raise PermissionDenied('This establishment order contains an unassigned Tour Package booking.')
    total = sum((getattr(b, 'total_bill', 0) for _, b in resolved), 0)
    # Django templates intentionally disallow attributes beginning with an
    # underscore (for example booking._meta). Prepare the display label here
    # instead of reaching into model internals from the template.
    display_rows = [
        (key, booking, getattr(booking._meta, 'verbose_name', booking.__class__.__name__))
        for key, booking in resolved
    ]
    summary_rows = []
    for _, booking in resolved:
        app = booking._meta.app_label
        establishment = None
        if app == 'hotels':
            room_entry = booking.room_entries.select_related('room__hotel').first()
            establishment = room_entry.room.hotel if room_entry else None
        elif app == 'resorts':
            establishment = booking.unit.resort
        elif app == 'staycations':
            establishment = booking.staycation
        elif app == 'restaurants':
            establishment = booking.table.restaurant
        elif app == 'activities':
            establishment = booking.activity.provider
        elif app == 'tour_package':
            establishment = booking.package
        elif app == 'landmarks':
            establishment = booking.destination
        elif app == 'airlines':
            establishment = booking.flight.airline
        elif app == 'transportation':
            establishment = booking.vehicle.agency

        image_url = ''
        if establishment is not None:
            if app == 'airlines':
                photo = getattr(establishment, 'logo_photo', None)
            else:
                photos = getattr(establishment, 'photos', None)
                photo = photos.first() if photos is not None else None
            image = getattr(photo, 'image', None)
            if image and getattr(image, 'name', ''):
                try:
                    image_url = image.url
                except (ValueError, OSError):
                    image_url = ''
                if image_url and not meta.get('establishment_image'):
                    meta['establishment_image'] = image_url
        if not image_url and app == 'activities':
            activity_image = getattr(booking.activity, 'image', None)
            if activity_image and getattr(activity_image, 'name', ''):
                try:
                    image_url = activity_image.url
                except (ValueError, OSError):
                    image_url = ''

        start_date = getattr(booking, 'check_in', None)
        end_date = getattr(booking, 'check_out', None)
        if app == 'airlines':
            start_date = getattr(booking.flight, 'departure_time', None)
        quantity = getattr(booking, 'number_of_rooms', None)
        if quantity is None:
            quantity = getattr(booking, 'quantity', None)
        quantity_label = 'Rooms' if app == 'hotels' else 'Selected items'
        breakdown = []
        if app == 'hotels':
            breakdown = [
                ('Room subtotal', getattr(booking, 'room_bill', 0)),
                ('Optional services', getattr(booking, 'services_bill', 0)),
                ('Amenities', getattr(booking, 'amenities_bill', 0)),
            ]
        summary_rows.append({
            'name': str(booking),
            'reference': getattr(booking, 'booking_reference', '') or f'Booking {booking.pk}',
            'label': getattr(booking._meta, 'verbose_name', booking.__class__.__name__).title(),
            'start_date': start_date,
            'end_date': end_date,
            'amount': getattr(booking, 'total_bill', 0),
            'quantity': quantity or 1,
            'quantity_label': quantity_label,
            'breakdown': breakdown,
        })
    meta.setdefault('establishment_image', '')
    if request.method != 'POST':
        return render(request, 'transactions/establishment_booking.html', {
            'rows': display_rows, 'summary_rows': summary_rows,
            'meta': meta, 'total': total,
        })

    method = request.POST.get('payment_method', 'GCASH')
    pay_later = request.POST.get('pay_later') == 'on'
    with db_transaction.atomic():
        order = TravelOrder.objects.create(
            customer=request.user,
            status=TravelOrder.Status.PENDING,
            total_amount=total,
            balance_due=total,
            payment_method=method,
        )
        items = []
        for _, booking in resolved:
            service = booking._meta.app_label
            amount = getattr(booking, 'total_bill', 0)
            desc = str(booking)
            items.append({'label': service.replace('_', ' ').title(), 'description': desc,
                          'quantity': 1, 'rate': amount, 'amount': amount})
            ct = ContentType.objects.get_for_model(booking)
            TravelOrderItem.objects.create(order=order, content_type=ct, object_id=booking.pk,
                                           service=service, description=desc, amount=amount)

        bill = create_bill(service='bundle', customer=request.user, items=items)
        order.bill = bill
        order.save(update_fields=['bill'])

        if not pay_later:
            record_payment(customer=request.user, amount=total, method=method,
                           service='bundle', description=f'ATrue establishment order {order.order_reference}', bill=bill)
            # Bookings stay PENDING — each reservation officer confirms before
            # the customer holds a CONFIRMED booking.
        else:
            pass

        log_activity(request.user, 'Created establishment booking order',
                     f'{order.order_reference}: {meta.get("establishment_name", "Establishment")} · {len(resolved)} item(s)')
        record_transaction('BOOKING', make_reference('ORD'), request.user,
                           f'One-establishment booking {order.order_reference}')
        clear(request)

    if pay_later:
        messages.success(request, f'Booking order {order.order_reference} created. Payment is pending.')
    else:
        messages.success(request, f'Booking order {order.order_reference} submitted. Payment is pending Billing Officer confirmation.')
    return redirect('transactions:order_detail', order.id)


@login_required
def establishment_booking_clear(request):
    from .establishment_flow import clear
    if request.method == 'POST':
        clear(request)
    return redirect('home')
