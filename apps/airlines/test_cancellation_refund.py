from datetime import date, time, timedelta
from decimal import Decimal
import tempfile

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from airlines import services
from airlines.models import Airline, Booking, Flight, FlightItinerary
from establishments.models import establishment_for_instance
from notifications.models import Notification
from simulation.models import (
    SimulationAssignmentTaskCompletion, SimulationRoleAssignment,
    SimulationSession,
)
from simulation.task_routing import task_operation_for
from transactions.models import Bill, Cancellation, Payment

User = get_user_model()


class CancellationRefundTests(TestCase):

    def setUp(self):
        self.passenger = User.objects.create_user(
            'refund-passenger', password='pw',
            account_type=User.AccountType.STUDENT)
        self.officer = User.objects.create_user(
            'refund-officer', password='pw',
            account_type=User.AccountType.STUDENT)
        self.airline = Airline.objects.create(name='Refund Air')
        departs = timezone.now() + timedelta(days=7)
        self.flight = Flight.objects.create(
            airline=self.airline, origin='Manila', destination='Cebu',
            departure_time=departs, arrival_time=departs + timedelta(hours=2))
        self.booking = Booking.objects.create(
            passenger=self.passenger, flight=self.flight,
            status=Booking.Status.CONFIRMED, total_bill=Decimal('1000.00'),
            amount_paid=Decimal('1000.00'), balance_due=Decimal('0.00'))
        self.bill = Bill.objects.create(
            service='flight', customer=self.passenger,
            total_amount=Decimal('1000.00'), amount_paid=Decimal('1000.00'),
            balance_due=Decimal('0.00'), status=Bill.Status.FULLY_PAID)
        self.bill.link_to_booking(self.booking)
        self.bill.save()
        self.payment = Payment.objects.create(
            bill=self.bill, customer=self.passenger, amount=Decimal('1000.00'),
            method='GCASH', status=Payment.Status.PAID, paid_at=timezone.now())

    def _cancellation(self):
        return Cancellation.objects.get(object_id=self.booking.pk)

    def test_request_requires_a_reason(self):
        with self.assertRaises(services.AirlineWorkflowError) as caught:
            services.request_cancellation_refund(
                self.booking, self.passenger, reason='   ')

        self.assertEqual(caught.exception.code, 'reason_required')
        self.assertFalse(
            Cancellation.objects.filter(object_id=self.booking.pk).exists())

    def test_request_does_not_cancel_or_refund_before_review(self):
        cancellation = services.request_cancellation_refund(
            self.booking, self.passenger, reason='Change of plans')

        self.booking.refresh_from_db()
        self.payment.refresh_from_db()
        self.bill.refresh_from_db()
        self.assertEqual(cancellation.status, Cancellation.Status.REQUESTED)
        self.assertEqual(cancellation.reason, 'Change of plans')
        self.assertEqual(self.booking.status, Booking.Status.CONFIRMED)
        self.assertEqual(self.payment.status, Payment.Status.PAID)
        self.assertEqual(self.bill.amount_paid, Decimal('1000.00'))

    def test_a_second_request_is_prevented_while_pending(self):
        services.request_cancellation_refund(
            self.booking, self.passenger, reason='Change of plans')

        with self.assertRaises(services.AirlineWorkflowError) as caught:
            services.request_cancellation_refund(
                self.booking, self.passenger, reason='Again')

        self.assertEqual(caught.exception.code, 'request_pending')
        self.assertEqual(
            Cancellation.objects.filter(object_id=self.booking.pk).count(), 1)

    def test_approval_refunds_the_full_fare_for_a_refundable_booking(self):
        cancellation = services.request_cancellation_refund(
            self.booking, self.passenger, reason='Change of plans')

        result = services.process_cancellation_refund(
            cancellation, self.officer, approve=True, remarks='Approved.')

        self.booking.refresh_from_db()
        self.payment.refresh_from_db()
        self.bill.refresh_from_db()
        cancellation.refresh_from_db()
        self.assertEqual(result['refunded'], Decimal('1000.00'))
        self.assertEqual(self.booking.status, Booking.Status.CANCELLED)
        self.assertEqual(self.payment.status, Payment.Status.REFUNDED)
        self.assertEqual(self.bill.amount_paid, Decimal('0.00'))
        self.assertEqual(cancellation.status, Cancellation.Status.APPROVED)
        self.assertEqual(cancellation.refund_amount, Decimal('1000.00'))
        self.assertEqual(cancellation.processed_by, self.officer)

        self.client.force_login(self.passenger)
        page = self.client.get(
            reverse('airlines:booking_detail', args=[self.booking.pk]))
        self.assertContains(page, 'Cancellation Approved')

    def test_approval_retains_the_cancellation_fee(self):
        self.booking.itinerary = FlightItinerary.objects.create(
            airline=self.airline, is_refundable=True,
            cancellation_fee=Decimal('250.00'))
        self.booking.save(update_fields=['itinerary'])
        cancellation = services.request_cancellation_refund(
            self.booking, self.passenger, reason='Change of plans')

        result = services.process_cancellation_refund(
            cancellation, self.officer, approve=True)

        self.payment.refresh_from_db()
        self.bill.refresh_from_db()
        cancellation.refresh_from_db()
        self.assertEqual(result['refunded'], Decimal('750.00'))
        self.assertEqual(self.payment.status, Payment.Status.PARTIALLY_REFUNDED)
        self.assertEqual(self.payment.refunded_amount, Decimal('750.00'))
        self.assertEqual(self.bill.amount_paid, Decimal('250.00'))
        self.assertEqual(cancellation.refund_amount, Decimal('750.00'))
        self.assertEqual(cancellation.cancellation_fee, Decimal('250.00'))

    def test_approval_of_a_non_refundable_fare_returns_nothing(self):
        self.booking.itinerary = FlightItinerary.objects.create(
            airline=self.airline, is_refundable=False,
            cancellation_fee=Decimal('0.00'))
        self.booking.save(update_fields=['itinerary'])
        cancellation = services.request_cancellation_refund(
            self.booking, self.passenger, reason='Change of plans')

        result = services.process_cancellation_refund(
            cancellation, self.officer, approve=True)

        self.booking.refresh_from_db()
        self.payment.refresh_from_db()
        self.assertEqual(result['refunded'], Decimal('0.00'))
        self.assertEqual(self.booking.status, Booking.Status.CANCELLED)
        self.assertEqual(self.payment.status, Payment.Status.PAID)
        self.assertEqual(self.payment.refunded_amount, Decimal('0.00'))

    def test_rejection_keeps_the_booking_and_payment_untouched(self):
        cancellation = services.request_cancellation_refund(
            self.booking, self.passenger, reason='Change of plans')

        result = services.process_cancellation_refund(
            cancellation, self.officer, approve=False,
            remarks='Outside the refund window.')

        self.booking.refresh_from_db()
        self.payment.refresh_from_db()
        cancellation.refresh_from_db()
        self.assertFalse(result['approved'])
        self.assertEqual(result['refunded'], Decimal('0.00'))
        self.assertEqual(self.booking.status, Booking.Status.CONFIRMED)
        self.assertEqual(self.payment.status, Payment.Status.PAID)
        self.assertEqual(cancellation.status, Cancellation.Status.REJECTED)
        self.assertEqual(cancellation.review_remarks, 'Outside the refund window.')
        self.assertEqual(cancellation.processed_by, self.officer)

    def test_a_reviewed_request_cannot_be_processed_twice(self):
        cancellation = services.request_cancellation_refund(
            self.booking, self.passenger, reason='Change of plans')
        services.process_cancellation_refund(
            cancellation, self.officer, approve=False)

        with self.assertRaises(services.AirlineWorkflowError) as caught:
            services.process_cancellation_refund(
                cancellation, self.officer, approve=True)

        self.assertEqual(caught.exception.code, 'request_reviewed')

    def test_airline_billing_officer_only_confirms_payments(self):
        instructor = User.objects.create_user(
            'airline-instructor', password='pw',
            account_type=User.AccountType.INSTRUCTOR)
        session = SimulationSession.objects.create(
            name='Airline Simulation', instructor=instructor,
            status=SimulationSession.Status.ACTIVE,
            session_date=date.today(), start_time=time.min, end_time=time.max)
        establishment = establishment_for_instance(self.airline, create=True)
        assignment = SimulationRoleAssignment.objects.create(
            student=self.officer, assigned_by=instructor,
            role='AIRLINE_BILLING_OFFICER', session=session,
            establishment=establishment)
        cancellation = services.request_cancellation_refund(
            self.booking, self.passenger, reason='Change of plans')

        self.client.force_login(self.officer)
        client_session = self.client.session
        client_session['active_simulation_task_assignment'] = assignment.pk
        client_session.save()

        page = self.client.get(reverse('transactions:payment_review'))
        self.assertNotContains(page, 'Refund request')
        self.assertNotContains(page, 'Approve refund')
        self.assertNotContains(page, 'Reject request')

        response = self.client.post(
            reverse('transactions:payment_review'),
            {'cancellation_id': cancellation.pk, 'action': 'approve_refund',
             'review_remarks': 'Approved.'})

        self.assertRedirects(response, reverse('transactions:payment_review'))
        self.booking.refresh_from_db()
        self.payment.refresh_from_db()
        cancellation.refresh_from_db()
        self.assertEqual(self.booking.status, Booking.Status.CONFIRMED)
        self.assertEqual(self.payment.status, Payment.Status.PAID)
        self.assertEqual(cancellation.status, Cancellation.Status.REQUESTED)
        self.assertIsNone(cancellation.processed_by)

    def test_airline_billing_task_shows_submitted_passenger_payment(self):
        instructor = User.objects.create_user(
            'airline-payment-instructor', password='pw',
            account_type=User.AccountType.INSTRUCTOR)
        session = SimulationSession.objects.create(
            name='Airline Payment Simulation', instructor=instructor,
            status=SimulationSession.Status.ACTIVE,
            session_date=date.today(), start_time=time.min, end_time=time.max)
        establishment = establishment_for_instance(self.airline, create=True)
        assignment = SimulationRoleAssignment.objects.create(
            student=self.officer, assigned_by=instructor,
            role='AIRLINE_BILLING_OFFICER', session=session,
            establishment=establishment)
        reservation_agent = User.objects.create_user(
            'airline-reservation-agent', password='pw',
            account_type=User.AccountType.STUDENT)
        reservation_assignment = SimulationRoleAssignment.objects.create(
            student=reservation_agent, assigned_by=instructor,
            role='AIRLINE_RESERVATION_AGENT', session=session,
            establishment=establishment)
        front_desk = User.objects.create_user(
            'airline-front-desk', password='pw',
            account_type=User.AccountType.STUDENT)
        front_desk_assignment = SimulationRoleAssignment.objects.create(
            student=front_desk, assigned_by=instructor,
            role='AIRLINE_FRONT_DESK', session=session,
            establishment=establishment)
        legacy_front_desk = User.objects.create_user(
            'airline-legacy-front-desk', password='pw',
            account_type=User.AccountType.STUDENT)
        legacy_front_desk_assignment = SimulationRoleAssignment.objects.create(
            student=legacy_front_desk, assigned_by=instructor,
            role='AIRLINE_TICKETING_OFFICER',
            activity_name=session.name, establishment=establishment)
        separate_instructor = User.objects.create_user(
            'airline-separate-instructor', password='pw',
            account_type=User.AccountType.INSTRUCTOR)
        separate_session = SimulationSession.objects.create(
            name='Separate Front Desk Activity', instructor=separate_instructor,
            status=SimulationSession.Status.ACTIVE,
            session_date=date.today(), start_time=time.min, end_time=time.max)
        separate_session_front_desk = User.objects.create_user(
            'airline-front-desk-separate-session', password='pw',
            account_type=User.AccountType.STUDENT)
        separate_session_assignment = SimulationRoleAssignment.objects.create(
            student=separate_session_front_desk, assigned_by=separate_instructor,
            role='AIRLINE_FRONT_DESK', session=separate_session,
            establishment=establishment)
        passenger_assignment = SimulationRoleAssignment.objects.create(
            student=self.passenger, assigned_by=instructor,
            role='PASSENGER_AIRLINE', session=session)

        self.passenger.first_name = 'Arlyne'
        self.passenger.last_name = 'Udaundo'
        self.passenger.save(update_fields=['first_name', 'last_name'])
        other_airline = Airline.objects.create(name='PAL Express')
        establishment_for_instance(other_airline, create=True)
        other_flight = Flight.objects.create(
            airline=other_airline, origin='Manila', destination='Cebu',
            departure_time=self.flight.departure_time,
            arrival_time=self.flight.arrival_time)
        pending_booking = Booking.objects.create(
            passenger=self.passenger, flight=other_flight,
            status=Booking.Status.PENDING, total_bill=Decimal('0.00'))
        SimulationAssignmentTaskCompletion.objects.create(
            assignment=passenger_assignment,
            task_key='passenger_airline.book_flight',
            task_label='Book a flight',
            completion_event='CUSTOMER_BOOKING_SUBMITTED',
            booking_reference=pending_booking.booking_reference)
        pending_bill = Bill.objects.create(
            service='flight', customer=self.passenger,
            total_amount=Decimal('11600.00'), amount_paid=Decimal('0.00'),
            balance_due=Decimal('11600.00'), status=Bill.Status.UNPAID)
        pending_bill.link_to_booking(pending_booking)
        pending_bill.save()

        passenger_client = Client()
        passenger_client.force_login(self.passenger)
        passenger_session = passenger_client.session
        passenger_session['active_simulation_task_assignment'] = passenger_assignment.pk
        passenger_session.save()
        submitted = passenger_client.post(
            reverse('transactions:bill_detail', args=[pending_bill.pk]),
            {'action': 'pay', 'amount': '11600.00', 'payment_method': 'GCASH'})
        self.assertEqual(submitted.status_code, 302)
        pending_payment = Payment.objects.get(bill=pending_bill)
        self.assertEqual(pending_payment.status, Payment.Status.PENDING)
        self.assertTrue(Notification.objects.filter(
            recipient=self.officer,
            title='Flight payment awaiting verification',
            related_object_id=pending_booking.pk,
        ).exists())

        operation = task_operation_for(assignment)
        self.assertEqual(operation['route'], 'transactions:payment_review')

        self.client.force_login(self.officer)
        client_session = self.client.session
        client_session['active_simulation_task_assignment'] = assignment.pk
        client_session.save()
        page = self.client.get(reverse(operation['route']))

        self.assertEqual(page.status_code, 200, page.get('Location'))
        self.assertContains(page, 'Arlyne Udaundo')
        self.assertContains(page, 'PAL Express')
        self.assertContains(page, pending_booking.booking_reference)
        self.assertContains(page, 'Pending')
        self.assertContains(page, 'Confirm Payment')
        self.assertNotContains(page, 'Approve refund')

        confirmed = self.client.post(
            reverse('transactions:payment_review'),
            {'payment_id': pending_payment.pk, 'action': 'confirm_payment'})
        self.assertRedirects(confirmed, reverse('transactions:payment_review'))
        pending_bill.refresh_from_db()
        self.assertIsNotNone(pending_bill.verified_at)
        self.assertTrue(Notification.objects.filter(
            recipient=reservation_agent,
            message__contains=pending_booking.booking_reference,
            related_object_id=pending_booking.pk,
        ).exists())

        reservation_client = Client()
        reservation_client.force_login(reservation_agent)
        reservation_session = reservation_client.session
        reservation_session['active_simulation_task_assignment'] = reservation_assignment.pk
        reservation_session.save()
        self.assertTrue(SimulationAssignmentTaskCompletion.objects.filter(
            assignment=passenger_assignment,
            completion_event='PAYMENT_VERIFIED',
            booking_reference=pending_booking.booking_reference,
        ).exists())
        reservation_page = reservation_client.get(reverse('airlines:bookings'))
        self.assertEqual(reservation_page.status_code, 200)
        self.assertIn(
            pending_booking.pk,
            [booking.pk for booking in reservation_page.context['bookings'].object_list])
        self.assertContains(reservation_page, pending_booking.booking_reference)
        self.assertContains(reservation_page, '11600.00')
        detail_page = reservation_client.get(reverse(
            'airlines:booking_detail', args=[pending_booking.pk]))
        self.assertEqual(detail_page.status_code, 200)
        front_desk_client = Client()
        front_desk_client.force_login(front_desk)
        front_desk_session = front_desk_client.session
        front_desk_session['active_simulation_task_assignment'] = front_desk_assignment.pk
        front_desk_session.save()
        before_reservation_confirmation = front_desk_client.get(
            reverse('airlines:bookings'))
        self.assertNotIn(
            pending_booking.pk,
            [booking.pk for booking in before_reservation_confirmation.context[
                'bookings'].object_list])

        reservation_confirmed = reservation_client.post(
            reverse('airlines:booking_detail', args=[pending_booking.pk]),
            {'action': 'confirm'})
        self.assertRedirects(
            reservation_confirmed,
            reverse('airlines:booking_detail', args=[pending_booking.pk]))
        pending_booking.refresh_from_db()
        self.assertEqual(pending_booking.status, Booking.Status.CONFIRMED)
        SimulationAssignmentTaskCompletion.objects.filter(
            assignment=passenger_assignment,
            booking_reference=pending_booking.booking_reference,
        ).delete()
        pending_booking.confirmed_by = None
        pending_booking.save(update_fields=['confirmed_by'])

        front_desk_page = front_desk_client.get(reverse('airlines:bookings'))
        self.assertEqual(front_desk_page.status_code, 200)
        self.assertIn(
            pending_booking.pk,
            [booking.pk for booking in front_desk_page.context['bookings'].object_list])
        self.assertContains(front_desk_page, pending_booking.booking_reference)
        self.assertContains(front_desk_page, '11600.00')
        front_desk_detail = front_desk_client.get(reverse(
            'airlines:booking_detail', args=[pending_booking.pk]))
        self.assertEqual(front_desk_detail.status_code, 200)
        self.assertContains(front_desk_detail, '11600.00')
        self.assertTrue(front_desk_detail.context['can_mark_travelled'])
        self.assertContains(front_desk_detail, 'Check-In Passenger')
        self.assertNotContains(front_desk_detail, 'Request Cancellation &amp; Refund')
        self.assertNotContains(front_desk_detail, 'Modify Booking')
        checkin = front_desk_client.post(
            reverse('airlines:booking_detail', args=[pending_booking.pk]),
            {'action': 'checkin'})
        self.assertRedirects(
            checkin, reverse('airlines:booking_detail', args=[pending_booking.pk]))
        pending_booking.refresh_from_db()
        self.assertEqual(pending_booking.status, Booking.Status.CHECKED_IN)

        legacy_front_desk_client = Client()
        legacy_front_desk_client.force_login(legacy_front_desk)
        legacy_session = legacy_front_desk_client.session
        legacy_session['active_simulation_task_assignment'] = legacy_front_desk_assignment.pk
        legacy_session.save()
        legacy_list = legacy_front_desk_client.get(reverse('airlines:bookings'))
        self.assertEqual(legacy_list.status_code, 200)
        self.assertIn(
            pending_booking.pk,
            [booking.pk for booking in legacy_list.context['bookings'].object_list])

        separate_session_client = Client()
        separate_session_client.force_login(separate_session_front_desk)
        separate_session_cookie = separate_session_client.session
        separate_session_cookie['active_simulation_task_assignment'] = separate_session_assignment.pk
        separate_session_cookie.save()
        separate_session_list = separate_session_client.get(reverse('airlines:bookings'))
        self.assertEqual(separate_session_list.status_code, 200)
        self.assertIn(
            pending_booking.pk,
            [booking.pk for booking in separate_session_list.context['bookings'].object_list])
        separate_session_detail = separate_session_client.get(reverse(
            'airlines:booking_detail', args=[pending_booking.pk]))
        self.assertEqual(separate_session_detail.status_code, 200)

    @override_settings(
        DEBUG=True, SUPABASE_PRIVATE_STORAGE_CONFIGURED=False,
        MEDIA_ROOT=tempfile.mkdtemp())
    def test_a_passenger_can_submit_a_request_from_the_booking_page(self):
        self.client.force_login(self.passenger)

        response = self.client.post(
            reverse('airlines:booking_detail', args=[self.booking.pk]),
            {'action': 'cancel', 'manager_remarks': 'Change of plans',
             'proof_type': 'ID',
             'proof': SimpleUploadedFile('id.png', b'proof', content_type='image/png')})

        self.assertRedirects(
            response, reverse('airlines:booking_detail', args=[self.booking.pk]))
        self.booking.refresh_from_db()
        self.payment.refresh_from_db()
        cancellation = self._cancellation()
        self.assertEqual(self.booking.status, Booking.Status.CONFIRMED)
        self.assertEqual(self.payment.status, Payment.Status.PAID)
        self.assertEqual(cancellation.status, Cancellation.Status.REQUESTED)
        self.assertEqual(cancellation.reason, 'Change of plans')

        page = self.client.get(
            reverse('airlines:booking_detail', args=[self.booking.pk]))
        self.assertContains(page, 'Cancellation Request Pending Review')
